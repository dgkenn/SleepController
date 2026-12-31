import Foundation
import Observation
import UIKit
import WidgetKit

/// The app's live state: the bed's status, polled every few seconds while the app is open, and
/// every action the screens can take. Actions refresh the status right after, and push the new
/// state to the widget, the Watch and the alarm notifications.
@MainActor
@Observable
final class AppModel {
    var status: BedStatus? = Store.shared.lastStatus
    var error: String?
    var busy: String?
    /// Actions on their way to the box: a second tap on the same button while the first is
    /// still in flight is dropped (a double-tapped Snooze snoozed twice).
    private var inFlight: Set<String> = []
    /// Auto / Manual / View and the power switch as just chosen, until the box confirms: the
    /// control showed the old value for a second or two after a tap, then jumped.
    var pendingMode: String?
    var pendingPower: Bool?
    private var pendingAt: Date?
    var shownMode: String { pendingMode ?? status?.mode ?? "auto" }
    var shownPower: Bool { pendingPower ?? status?.powerOn ?? true }
    /// "Never warmer than" as just chosen (°F, 0 = off), until the box shows it.
    var pendingAutoMax: Double?
    private var pendingAutoMaxAt: Date?
    var shownAutoMax: Double { pendingAutoMax ?? status?.autoLimit?.setting ?? 0 }
    var pendingMorningMax: Double?
    private var pendingMorningMaxAt: Date?
    var shownMorningMax: Double { pendingMorningMax ?? status?.autoLimit?.morningSetting ?? 0 }
    /// True when the last status poll couldn't reach the bed's computer (it is off or offline):
    /// the Bed tab then shows the offline card with direct Eight Sleep control.
    var boxUnreachable = false
    /// Several polls in a row failed although the bed's computer answers (an error reply): the
    /// Bed tab says so in one calm line. A single dropped poll changes nothing on screen.
    var pollTrouble = false

    /// The tab showing (Bed, Data, Today, Settings): an insight's button can switch it.
    var tab: BedTab = .bed
    /// When "Full app" was tapped during a night. The black night screen is back 5 minutes
    /// later, when the app comes to the front again, or when a night starts (NightMode).
    var nightFullSince: Date?

    // +/- taps: batched (TapBatcher), shown at once, confirmed against the box.
    var batch = TapBatcher()
    /// The level the dial shows until the box confirms it (nil: show the box's own).
    var optimisticLevel: Double?
    private var optimisticAt: Date?
    var dialNote: String?
    /// Bumped on a refused or failed tap (drives the error haptic).
    var dialRefusals = 0
    /// A dial change is on its way to the bed's computer right now.
    var sending = false
    private var sendsInFlight = 0
    private var sendTask: Task<Void, Never>?
    /// The bed's status showed the last change ("Bed applied ✓" for a few seconds).
    var dialAppliedAt: Date?
    /// Bumped each time the bed confirms a dial change (the success haptic).
    var dialApplies = 0
    /// Why the last dial change failed (SendLine); `failedTarget` is where Retry goes.
    var dialFailure: String?
    /// Where the dial was taken to when a send failed: Retry goes there from where the bed is
    /// now (counted then, so a send that did arrive is not counted twice).
    private var failedTarget: Double?
    /// Send loops running (a request, or the wait before its next try).
    private var sendActive = 0
    /// A request is on its way right now: newer taps wait for its answer, then go.
    private var requestOut = false
    private var flushWaiting = false
    /// The newest send; an older one that fails stops trying (its target is inside the newer).
    private var sendGen = 0
    private var settleTask: Task<Void, Never>?
    private var settleStart = Date.distantPast
    /// The bed's split-sides card (GET / PUT /bed/sides).
    let sides = SidesModel()

    /// While the box has your change and is putting it on the bed, the line under the dial says
    /// so ("Setting 84°F…") instead of "Sent"; nil on an older box.
    var dialSentLine: String? {
        guard let want = optimisticLevel, !sending, batch.pending == 0 else { return nil }
        return HeldTemp.sentLine(status: status, wanted: want)
    }

    /// The dial's state line: "+2 · Sending…" → "Sending…" → "Sent" → "Bed applied ✓".
    var dialPhase: SendPhase {
        SendLine.dial(pending: batch.pending, sending: sending, awaitingBed: optimisticLevel != nil,
                      applied: dialAppliedAt != nil, failure: dialFailure)
    }

    // Every other action (snooze, I'm awake, going to sleep, mode, power, ...), by name.
    struct Mark: Equatable {
        var phase: SendPhase
        var at: Date
    }
    /// Each action's way to the bed: sending, sent, applied (the status shows it), or failed.
    var marks: [String: Mark] = [:]
    /// How the bed's status shows that an action took (by action name).
    private var confirms: [String: (BedStatus) -> Bool] = [:]
    /// Bumped as an action starts, is confirmed by the bed, or fails: the haptics.
    var actionTaps = 0
    var actionConfirms = 0
    var actionFailures = 0
    /// Until when the last app change holds before Autopilot takes over (Auto mode only).
    var holdUntil: Date? = Store.shared.defaults.object(forKey: "hold.until") as? Date

    /// Bed alerts (water tank empty, Pod offline, ...), every 5 min.
    var alerts: [BedAlert] = []
    private var alertsAt: Date?
    /// This morning's "how rested?" is still due.
    var checkinDue = false
    private var checkinAt: Date?
    /// The last three weeks of nights, for the morning card and trends (every 30 min).
    var recentNights: [NightBrief] = []
    private var nightsAt: Date?
    /// True unless the box answered 401 (its login is switched on): then the sign-in screen shows.
    var loggedIn: Bool = true
    var lastUpdated: Date? = Store.shared.lastStatusAt

    /// The day at a glance (GET /watch/today) and where you are: the Bed tab's hero follows them.
    /// Cached (under a day old) so Bed opens as it was last time: without it the day's cards
    /// arrived a moment after launch and pushed the dial down under a finger.
    var today: WatchToday? = AppModel.cachedToday()
    var place: Place = .unknown
    /// Nothing opens by itself before the first look at where you are.
    private var placeProbed = false
    var presence: Place {
        AutoOpen.presence(geofence: Store.shared.atHome, place: place,
                          boxAway: status?.away ?? today?.away)
    }
    /// For what opens by itself (`AutoOpen.certain`).
    var autoPresence: Place {
        AutoOpen.certain(geofence: Store.shared.atHome, place: place,
                         boxAway: status?.away ?? today?.away)
    }
    private var todayAt: Date?
    private var roomAt: Date?

    /// Last night's asked temperatures (GET /bed/report), every 10 min; nil on an older box.
    var bedReport: BedReport?
    private var bedReportAt: Date?

    // The Bed tab's hero ("the one thing now") and insight feed, from the box. Both are kept
    // for the next launch like `today`, so the screen opens as it was and nothing jumps.
    enum FeedState: Equatable {
        /// Not answered yet and nothing kept: rows are held open with placeholders.
        case loading
        case ready
        /// The box has no feed (404): the section is not shown.
        case missing
        /// Never loaded and the box did not answer.
        case failed
    }
    var insightNow: InsightNow? = AppModel.cachedNow()
    /// The box has no /insights/now: the hero is the day's own card.
    var nowMissing: Bool = AppModel.cachedFlag("phone.insights.now.missing")
    /// The first /insights/now of this launch is back (or 2.5 s have passed).
    var nowTried = false
    var feed: [InsightItem] = AppModel.cachedFeed()
    var feedMore = false
    var feedState: FeedState = AppModel.cachedFeedState()
    /// A dismissal that did not reach the box, said in the feed itself.
    var feedNote: String?
    private var insightsAt: Date?
    private var insightTask: Task<Void, Never>?
    private var dismissed: Set<String> = []

    /// The hero waits (as a placeholder of the same size) for the first /insights/now.
    var heroPending: Bool { !nowTried && !nowMissing && insightNow == nil }

    private static func cachedFlag(_ key: String) -> Bool {
        Store.testBox == nil && Store.shared.defaults.bool(forKey: key)
    }

    private static func cachedData(_ key: String, maxAgeS: Double) -> Data? {
        guard Store.testBox == nil,
              let at = Store.shared.defaults.object(forKey: key + ".at") as? Date,
              Date().timeIntervalSince(at) < maxAgeS else { return nil }
        return Store.shared.defaults.data(forKey: key)
    }

    /// "Now" is about this part of the day: kept for half an hour.
    private static func cachedNow() -> InsightNow? {
        guard let d = cachedData("phone.insights.now", maxAgeS: 1800) else { return nil }
        return InsightNow.decode(d)
    }

    private static func cachedFeed() -> [InsightItem] {
        guard let d = cachedData("phone.insights.feed", maxAgeS: 24 * 3600) else { return [] }
        return InsightFeed.decode(d)?.items ?? []
    }

    private static func cachedFeedState() -> FeedState {
        if cachedData("phone.insights.feed", maxAgeS: 24 * 3600) != nil { return .ready }
        return cachedFlag("phone.insights.feed.missing") ? .missing : .loading
    }

    private static func cachedToday() -> WatchToday? {
        guard Store.testBox == nil,             // each UI test starts from its own scenario
              let at = Store.shared.defaults.object(forKey: "phone.today.at") as? Date,
              Date().timeIntervalSince(at) < 18 * 3600,
              let d = Store.shared.defaults.data(forKey: "phone.today") else { return nil }
        return try? JSON.decoder.decode(WatchToday.self, from: d)
    }

    private let api = APIClient.shared
    private var pollTask: Task<Void, Never>?
    private var clockTask: Task<Void, Never>?

    /// The screens' clock ("8 h until your alarm", "updated 1 min ago", the day's phase), moved
    /// every 15 s while the app is open. It replaced SwiftUI TimelineViews, which the simulator
    /// caught holding the main thread for up to 15 s at a time inside SwiftUI's own update
    /// (2026-12-15): every tap waited behind them.
    var clock = Date()

    func startPolling() {
        pollTask?.cancel()
        pollTask = Task { [weak self] in
            while !Task.isCancelled {
                await self?.refresh()
                try? await Task.sleep(nanoseconds: 5_000_000_000)
            }
        }
        // Picked up during a night: the Bed tab's black night screen, whatever was showing.
        if status?.isSessionRunning ?? false {
            tab = .bed
            nightFullSince = nil
        }
        if !nowTried {
            // the hero's placeholder never waits longer than this for the box
            Task { [weak self] in
                try? await Task.sleep(nanoseconds: 2_500_000_000)
                self?.nowTried = true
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

    func stopPolling() {
        pollTask?.cancel()
        pollTask = nil
        clockTask?.cancel()
        clockTask = nil
    }

    /// Bumped by every refresh; a reply that comes back after a newer refresh started is dropped
    /// (an old status overwriting a new one made the dial flick back).
    private var refreshGen = 0
    /// Failed polls in a row: one dropped poll is not news (it used to flash a banner and push
    /// every button down for 5 s).
    private var pollFailures = 0
    private var dayTask: Task<Void, Never>?
    private var lastShown: String?

    /// What the widgets, the Live Activity and the Watch show, coarsely: the status itself
    /// changes every poll (its timestamp, a sensor's decimals).
    private static func shownKey(_ s: BedStatus) -> String {
        func r(_ v: Double?, _ step: Double = 1) -> String {
            guard let v, v.isFinite else { return "-" }
            return String(Int((v / step).rounded()))
        }
        // one part a line: as one long literal the compiler gives up on it
        let alert: WakeAlert? = s.wakeAlert
        var parts: [String] = []
        parts.append(s.state ?? "")
        parts.append(s.mode ?? "")
        parts.append(String(s.powerOn ?? true))
        parts.append(s.wake?.wakeTime ?? "")
        parts.append(String(alert?.ringing ?? false))
        parts.append(alert?.snoozedUntil ?? "")
        parts.append(alert?.bed?.state ?? "")
        parts.append(alert?.bed?.time ?? "")
        parts.append(r(s.headingLevel))
        parts.append(r(s.bedNow?.nowLevel, 5))
        parts.append(r(s.room?.f))
        return parts.joined(separator: "|")
    }

    /// A night without the Watch's stream: launch the Watch app into it (at most every 10 min),
    /// unless you are away (`AutoOpen`).
    static func kickWatchIfNeeded(_ s: BedStatus, presence: Place) {
        guard Store.testBox == nil, s.needsWatchStream,
              AutoOpen.allowed(sessionRunning: s.isSessionRunning, presence: presence,
                               now: Date()) else { return }
        let key = "watch.kick.at"
        let last = Store.shared.defaults.object(forKey: key) as? Date ?? .distantPast
        guard Date().timeIntervalSince(last) > 600 else { return }
        Store.shared.defaults.set(Date(), forKey: key)
        Bedtime.startWatch()
    }

    /// A night the Watch isn't covering (not sending for 5 min, or off the wrist): the nightstand
    /// phone listens instead, its sonar for breathing (`PhoneFallback`). Only while the app is
    /// in the foreground -- iOS starts the microphone nowhere else; once started, the audio
    /// background mode keeps it going through the night. The box switches the sonar off again
    /// once the Watch is back.
    static func coverNightIfNeeded(_ s: BedStatus) {
        let mon = NightstandMonitor.shared
        let key = "nightstand.auto.at"
        let last = Store.shared.defaults.object(forKey: key) as? Date
        // Not under the UI tests (a simulated box): the microphone permission sheet would
        // cover the night screen and swallow every tap (2026-12-15 full iPhone lane).
        guard Store.testBox == nil, UIApplication.shared.applicationState == .active,
              PhoneFallback.shouldListen(sessionRunning: s.isSessionRunning, watch: s.watchStream,
                                         listening: mon.running, lastAttempt: last,
                                         stoppedAt: NightstandMonitor.stoppedAt) else { return }
        Store.shared.defaults.set(Date(), forKey: key)
        Task { await mon.start() }
    }

    func refresh() async {
        guard loggedIn else { return }
        // the hero and the feed: on their own, never in the way of the status poll
        if insightTask == nil {
            insightTask = Task { [weak self] in
                await self?.refreshInsights()
                self?.insightTask = nil
            }
        }
        refreshGen &+= 1
        let gen = refreshGen
        do {
            let s = try await api.status()
            guard gen == refreshGen else { return }
            let shown = Self.shownKey(s)
            let changed = shown != lastShown
            lastShown = shown
            let changedWake = s.wake != status?.wake || s.wakeAlert != status?.wakeAlert
            status = s
            lastUpdated = Date()
            pollFailures = 0
            pollTrouble = false
            let pendingOld = Date().timeIntervalSince(pendingAt ?? .distantPast) > 15
            if let m = pendingMode, s.mode == m || pendingOld { pendingMode = nil }
            if let p = pendingPower, s.powerOn == p || pendingOld { pendingPower = nil }
            let limitOld = Date().timeIntervalSince(pendingAutoMaxAt ?? .distantPast) > 90
            if let f = pendingAutoMax, s.autoLimit?.shows(f) == true || limitOld { pendingAutoMax = nil }
            let morningOld = Date().timeIntervalSince(pendingMorningMaxAt ?? .distantPast) > 90
            if let f = pendingMorningMax, s.autoLimit?.showsMorning(f) == true || morningOld {
                pendingMorningMax = nil
            }
            if error != nil && busy == nil { error = nil }
            boxUnreachable = false
            confirmOptimistic(s)
            confirmMarks(s)
            if placeProbed { Self.kickWatchIfNeeded(s, presence: autoPresence) }
            Self.coverNightIfNeeded(s)
            if changedWake { AlarmNotifications.shared.sync(with: s) }
            if changed {
                // only when something changed: every 5 s this reloaded every widget, rewrote the
                // Live Activity and messaged the Watch -- main-thread work that made taps lag
                if placeProbed { LiveNight.sync(with: s, presence: autoPresence) }
                WatchBridge.shared.push(status: s)
                WidgetCenter.shared.reloadAllTimelines()
            }
            // the day card, place and room: never in the way of the next status poll
            if dayTask == nil {
                dayTask = Task { [weak self] in
                    await self?.refreshDay()
                    self?.dayTask = nil
                }
            }
        } catch APIError.unauthorized {
            guard gen == refreshGen else { return }
            logout()
            error = APIError.unauthorized.errorDescription
        } catch {
            guard gen == refreshGen else { return }
            pollFailures += 1
            // a dropped poll keeps the last good status; say so only when it persists
            if pollFailures >= 3 || status == nil {
                if case APIError.unreachable = error {
                    boxUnreachable = true
                } else {
                    pollTrouble = true
                }
                self.error = error.localizedDescription
            }
        }
    }

    /// Every 10 min while open: the day card, home vs away, and the bedroom from HomeKit.
    func refreshDay(force: Bool = false) async {
        if force || todayAt == nil || Date().timeIntervalSince(todayAt!) > 600 {
            todayAt = Date()
            let p = await api.probePlace()
            if p != place, p == .home {
                // the home network answers: you are home (a backstop for the geofence)
                try? await api.presence(atHome: true, source: "phone-wifi")
            }
            place = p
            placeProbed = true
            if let s = status {
                Self.kickWatchIfNeeded(s, presence: autoPresence)
                LiveNight.sync(with: s, presence: autoPresence)
            }
            if let t = try? await api.watchToday() {
                today = t
                if let d = try? JSON.encoder.encode(t) {
                    Store.shared.defaults.set(d, forKey: "phone.today")
                    Store.shared.defaults.set(Date(), forKey: "phone.today.at")
                }
            }
        }
        if alertsAt == nil || Date().timeIntervalSince(alertsAt!) > 300 {
            alertsAt = Date()
            if let a = try? await api.activeAlerts() { alerts = a }
        }
        if force || checkinAt == nil || Date().timeIntervalSince(checkinAt!) > 600 {
            checkinAt = Date()
            if let c = try? await api.checkinStatus() { checkinDue = c.due ?? false }
        }
        if force || nightsAt == nil || Date().timeIntervalSince(nightsAt!) > 1800 {
            nightsAt = Date()
            if let n = try? await api.nights(limit: 21) { recentNights = n }
        }
        await refreshBedReport(force: force)
        if roomAt == nil || Date().timeIntervalSince(roomAt!) > 900 {
            roomAt = Date()
            await RoomSensors.shared.sync()
            await WorkRoomAir.shared.sync()
        }
    }

    /// A box without the report (404) hides the row; any other failure keeps what showed.
    func refreshBedReport(force: Bool = false) async {
        if !force, let at = bedReportAt, Date().timeIntervalSince(at) < 600 { return }
        bedReportAt = Date()
        do {
            bedReport = try await api.bedReport()
        } catch {
            if let e = error as? APIError, e.endpointMissing { bedReport = nil }
        }
    }

    func login(username: String, password: String) async {
        busy = "login"
        defer { busy = nil }
        do {
            try await api.login(username: username, password: password)
            loggedIn = true
            error = nil
            WatchBridge.shared.pushConfig()
            await refresh()
        } catch {
            self.error = error.localizedDescription
        }
    }

    func logout() {
        Store.shared.token = nil
        loggedIn = false
        stopPolling()
        WatchBridge.shared.pushConfig()
    }

    /// Run an action, show its error, then refresh.
    /// The newest action asked for while one of the same name was still on its way
    /// (`latestWins`): sent when the first is back.
    private var queued: [String: () async throws -> Void] = [:]

    /// One action to the box. A second tap on the same button while the first is in flight is
    /// dropped (a double-tapped Snooze snoozed twice) -- unless `latestWins`: for a control with
    /// several positions (Auto / Manual / View, power) the second tap is a DIFFERENT choice, and
    /// dropping it left the control showing a choice the bed never got.
    /// The action's mark goes Sending… → Sent, then "Bed applied ✓" once a status passes
    /// `confirm`; a failure stays on the mark ("Didn't reach the bed") for the screen's Retry.
    func run(_ name: String, latestWins: Bool = false, confirm: ((BedStatus) -> Bool)? = nil,
             _ action: @escaping () async throws -> Void) async {
        guard !inFlight.contains(name) else {
            if latestWins {
                queued[name] = action
                confirms[name] = confirm
            }
            return
        }
        inFlight.insert(name)
        busy = name
        actionTaps += 1
        confirms[name] = confirm
        mark(name, .sending)
        var failure: String?
        var next: (() async throws -> Void)? = action
        while let act = next {
            do {
                try await act()
                error = nil
                failure = nil
            } catch {
                self.error = error.localizedDescription
                failure = SendLine.reason(error)
            }
            next = queued.removeValue(forKey: name)
        }
        inFlight.remove(name)
        busy = inFlight.first
        if let why = failure {
            confirms[name] = nil
            mark(name, .failed(why))
            return
        }
        mark(name, .sent)
        // the daemon applies within ~1 s; the refresh after it must not hold every button
        // disabled (it did, for ~2 s after any tap)
        Task { [weak self] in
            try? await Task.sleep(nanoseconds: 1_200_000_000)
            await self?.refresh()
        }
    }

    // MARK: each action's state line

    func phase(_ name: String) -> SendPhase { marks[name]?.phase ?? .idle }

    /// The most recent of these actions that has something to say (a card with several buttons
    /// has one state line).
    func latest(_ names: [String]) -> (name: String, phase: SendPhase)? {
        var best: String?
        var bestAt = Date.distantPast
        for n in names {
            guard let m = marks[n], m.at >= bestAt else { continue }
            best = n
            bestAt = m.at
        }
        guard let b = best, let m = marks[b] else { return nil }
        return (b, m.phase)
    }

    private func mark(_ name: String, _ phase: SendPhase) {
        let at = Date()
        marks[name] = Mark(phase: phase, at: at)
        switch phase {
        case .applied:
            actionConfirms += 1
            clearMark(name, at: at, after: 4)
        case .failed:
            actionFailures += 1
            clearMark(name, at: at, after: 45)
        case .sent:
            // nothing in the status to watch for: "Sent" is the last word
            if confirms[name] == nil { clearMark(name, at: at, after: 4) }
        default:
            break
        }
    }

    /// The line goes quiet again, unless something newer was written on it meanwhile.
    private func clearMark(_ name: String, at: Date, after seconds: Double) {
        Task { [weak self] in
            try? await Task.sleep(nanoseconds: UInt64(seconds * 1_000_000_000))
            guard let self, self.marks[name]?.at == at else { return }
            self.marks[name] = nil
        }
    }

    /// "Sent" becomes "Bed applied ✓" when the bed's status shows the change.
    private func confirmMarks(_ s: BedStatus) {
        let now = Date()
        for (name, m) in marks {
            guard m.phase == .sent, let check = confirms[name] else { continue }
            if check(s) {
                confirms[name] = nil
                mark(name, .applied)
            } else if now.timeIntervalSince(m.at) > 20 {
                // never seen: the line goes quiet; the screen shows what the bed is doing
                confirms[name] = nil
                marks[name] = nil
            }
        }
    }

    // MARK: actions

    func dialStep(_ steps: Int) async {
        let level = status?.headingLevel ?? -40
        await run("dial") { try await self.api.dialStep(steps, fromLevel: level) }
    }

    /// The level the dial shows right now: pending taps on top of the confirmed or expected level.
    var shownLevel: Double? {
        guard let base = optimisticLevel ?? status?.headingLevel else { return nil }
        return batch.previewLevel(from: base)
    }

    /// One +/- tap. Shown at once; quick taps go to the box together 0.7 s after the last one.
    func tapDial(_ step: Int) {
        let base = optimisticLevel ?? status?.headingLevel ?? -40
        if batch.add(step, fromLevel: base, now: Date()) {
            dialNote = nil
            dialFailure = nil
            dialAppliedAt = nil
            failedTarget = nil
            // Only the 0.7 s wait is cancelled by the next tap, never a request already on its
            // way: cancelling that one made the dial snap back with "can't reach the bed" while
            // the bed had in fact taken the change (a tap a second after the last one).
            sendTask?.cancel()
            sendTask = Task { [weak self] in
                try? await Task.sleep(nanoseconds: 700_000_000)
                guard !Task.isCancelled else { return }
                self?.flushDial()
            }
        } else {
            let w = batch.waitS(now: Date())
            dialNote = w > 0 ? "That's as far as the bed goes in one go. One more step in \(w) s."
                             : "The dial is at its end."
            dialRefusals += 1
        }
    }

    /// Sends the waiting steps in a task of its own (see tapDial).
    private func flushDial() {
        Task { [weak self] in await self?.sendBatch() }
    }

    private func sendBatch() async {
        // One request at a time: taps that come while one is out wait for its answer, then
        // go on top of it (two requests could arrive in the other order).
        guard !requestOut else { flushWaiting = true; return }
        let base = optimisticLevel ?? status?.headingLevel ?? -40
        let (steps, deltaF) = batch.take(fromLevel: base, now: Date())
        guard steps != 0, abs(deltaF) > 0.01 else { return }
        let target: Double = max(-100, min(100, base + Double(steps) * 10))
        optimisticLevel = target
        optimisticAt = Date()
        sendGen += 1
        let gen: Int = sendGen
        sendsInFlight += 1
        sendActive += 1
        sending = true
        var failure: Error?
        var attempt = 0
        // The body is relative to `base` (an absolute level), so the same body sent twice
        // lands on the same level: a send that timed out may have arrived, and is safe to
        // repeat. Newer taps never repeat an older send: theirs starts from this target.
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
        sendsInFlight -= 1
        sendActive -= 1
        sending = sendsInFlight > 0
        let superseded: Bool = gen != sendGen || flushWaiting || batch.pending != 0
        if flushWaiting {
            flushWaiting = false
            flushDial()
        }
        if let e = failure {
            // newer taps are on their way and start from this target: nothing to roll back
            if superseded { return }
            // the dial goes back to what the bed has; the line offers the same change again
            optimisticLevel = nil
            optimisticAt = nil
            failedTarget = target
            dialFailure = SendLine.reason(e)
            dialRefusals += 1
            self.error = e.localizedDescription
            return
        }
        error = nil
        // the wait for the bed starts now that the box has it
        if optimisticLevel != nil { optimisticAt = Date() }
        if (status?.mode ?? "auto") == "auto" {
            let until = SleepWindow.holdUntil(changedAt: Date())
            holdUntil = until
            Store.shared.defaults.set(until, forKey: "hold.until")
        }
        startSettling()
    }

    /// While a change is being set, look at the bed every 3 s for up to a minute (the box says
    /// "setting" → "on" within seconds), then back to the ordinary 5 s poll. Never in the
    /// background.
    func startSettling() {
        guard UIApplication.shared.applicationState != .background else { return }
        settleStart = Date()
        guard settleTask == nil else { return }
        settleTask = Task { [weak self] in
            try? await Task.sleep(nanoseconds: 1_500_000_000)   // the daemon applies within ~1 s
            while !Task.isCancelled {
                guard let me = self else { return }
                await me.refresh()
                let foreground: Bool = UIApplication.shared.applicationState == .active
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

    /// "Didn't reach the bed · Retry": the dial goes where it was taken, from where the bed is.
    func retryDial() {
        let target: Double? = failedTarget
        failedTarget = nil
        dialFailure = nil
        guard let t = target else { return }
        let n: Int = NudgeRetry.stepsToReach(target: t, heading: status?.headingLevel)
        guard n != 0 else { return }
        let step: Int = n > 0 ? 1 : -1
        for _ in 0..<abs(n) { tapDial(step) }
    }

    /// Clear the expected level once the box reports it, or say so if it never does.
    private func confirmOptimistic(_ s: BedStatus) {
        guard let want = optimisticLevel, let at = optimisticAt else { return }
        // The box says whether it has your change (`app_hold`): then the dial stays on it while
        // it is put on the bed. An older box says nothing: the old 12 s rule.
        let verdict: HeldTemp.Verdict = HeldTemp.verdict(status: s, wanted: want,
                                                         age: Date().timeIntervalSince(at),
                                                         sending: sendActive > 0)
        if verdict == .applied {
            optimisticLevel = nil
            optimisticAt = nil
            dialNote = nil
            let now = Date()
            dialAppliedAt = now
            dialApplies += 1
            Task { [weak self] in
                try? await Task.sleep(nanoseconds: 4_000_000_000)
                guard let self, self.dialAppliedAt == now else { return }
                self.dialAppliedAt = nil
            }
        } else if verdict == .notTaken {
            failedTarget = want
            optimisticLevel = nil
            optimisticAt = nil
            dialFailure = SendLine.notTaken
            dialRefusals += 1
        }
    }

    /// The morning survey: rested 1-5 (sent as 0-10), and whatever else was answered.
    func submitCheckin(rested: Int, grogginess: Double?, awakenings: Int?, onset: String?,
                       factors: [String: Bool]?) async {
        await run("checkin") {
            try await self.api.checkin(rested: Double(rested) * 2, grogginess: grogginess,
                                       awakeningsFelt: awakenings, onsetFeel: onset, factors: factors)
        }
        if error == nil { checkinDue = false }
    }

    /// The choice shows at once (`pendingMode`); a failure puts the control back and keeps the
    /// choice for Retry.
    var failedMode: String?
    var failedPower: Bool?

    func setMode(_ mode: String) async {
        pendingMode = mode
        pendingAt = Date()
        failedMode = nil
        await run("mode", latestWins: true, confirm: { (s: BedStatus) -> Bool in s.mode == mode }) {
            try await self.api.setMode(mode)
        }
        if phase("mode").isFailed, !inFlight.contains("mode") {
            failedMode = pendingMode ?? mode
            pendingMode = nil
        }
    }

    func setPower(_ on: Bool) async {
        pendingPower = on
        pendingAt = Date()
        failedPower = nil
        await run("power", latestWins: true, confirm: { (s: BedStatus) -> Bool in s.powerOn == on }) {
            try await self.api.power(on)
        }
        if phase("power").isFailed, !inFlight.contains("power") {
            failedPower = pendingPower ?? on
            pendingPower = nil
        }
    }

    /// Auto's warm limit, shown at once; a failure puts the old value back (`failedAutoMax`
    /// keeps the choice for Retry).
    var failedAutoMax: Double?

    func setAutoMax(_ f: Double) async {
        pendingAutoMax = f
        pendingAutoMaxAt = Date()
        failedAutoMax = nil
        await run("autoMax", latestWins: true, confirm: { (s: BedStatus) -> Bool in
            s.autoLimit?.shows(f) == true
        }) {
            try await self.api.setAutoMax(f)
        }
        if phase("autoMax").isFailed, !inFlight.contains("autoMax") {
            failedAutoMax = pendingAutoMax ?? f
            pendingAutoMax = nil
        }
    }

    /// ...and the higher one toward morning, the same way.
    var failedMorningMax: Double?

    func setMorningMax(_ f: Double) async {
        pendingMorningMax = f
        pendingMorningMaxAt = Date()
        failedMorningMax = nil
        await run("morningMax", latestWins: true, confirm: { (s: BedStatus) -> Bool in
            s.autoLimit?.showsMorning(f) == true
        }) {
            try await self.api.setAutoMorningMax(f)
        }
        if phase("morningMax").isFailed, !inFlight.contains("morningMax") {
            failedMorningMax = pendingMorningMax ?? f
            pendingMorningMax = nil
        }
    }

    /// "How was the bed?" in the morning check-in: saved on the tap.
    func answerComfort(_ temperature: String) async {
        await run("comfort") { try await self.api.comfort(temperature: temperature) }
    }

    /// Answered already for last night (here, in a notification, on the Watch)?
    func comfortAnswered() async -> Bool {
        (try? await api.comfortAnswered()) ?? false
    }

    /// A Manual temperature (°F of water): applied by the daemon within a second.
    func setManualTemp(_ f: Double) async {
        await run("temp", latestWins: true) { try await self.api.setTemp(f) }
    }

    func snooze(minutes: Int? = nil) async {
        AlarmSwitch.markOn()        // the alarm is wanted again: stop retrying an "off"
        await run("snooze", confirm: { (s: BedStatus) -> Bool in s.wakeAlert?.snoozedUntil != nil }) {
            try await self.api.snooze(minutes: minutes)
        }
        AlarmNotifications.shared.snoozed(minutes: minutes ?? status?.wakeAlert?.snoozeMin ?? 9)
    }

    func wakeUp() async {
        await run("wake", confirm: { (s: BedStatus) -> Bool in !s.isSessionRunning }) {
            try await self.api.wakeUp()
        }
        if !phase("wake").isFailed {
            // "I'm awake" starts the morning light dose: Bed offers "Lights off" for a while
            wokeAt = Date()
            Store.shared.defaults.set(wokeAt, forKey: "woke.at")
            lightsOffAt = nil
        }
        AlarmNotifications.shared.cancelAll()
        await NightstandMonitor.shared.stop()
    }

    /// When "I'm awake" was last tapped here (the morning light came on then).
    var wokeAt: Date? = Store.shared.defaults.object(forKey: "woke.at") as? Date
    /// When "Lights off" was last tapped (hides the button until the next wake-up).
    var lightsOffAt: Date?

    /// Wake lights and the light-therapy lamp off now, and kept off for this wake-up.
    func lightsOff() async {
        await run("lights") { try await self.api.lightsOff() }
        if !phase("lights").isFailed { lightsOffAt = Date() }
    }

    /// The alarm stops and the lights go off and stay off; the night is not ended (stay in bed).
    /// Sent again if the network drops it, until the alarm is wanted again.
    func alarmOff() async {
        let started = Date()
        AlarmSwitch.markOff(started)
        AlarmNotifications.shared.cancelAll()      // at once: the request may take a while
        await run("alarm-off", confirm: { (s: BedStatus) -> Bool in
            s.wakeAlert?.ringing != true && s.wakeAlert?.snoozedUntil == nil
        }) {
            _ = try await AlarmRetry.send({ try await self.api.alarmOff() },
                                          cancelled: { AlarmSwitch.turnedOn(since: started) })
        }
        if !phase("alarm-off").isFailed { lightsOffAt = Date() }
    }

    /// From the smart window's start (lights rising) to an hour after the alarm, while a night
    /// runs or the alarm rings: Bed shows Snooze / Lights off / Alarm off / I'm awake.
    func alarmNear(now: Date = Date()) -> Bool {
        let s = status
        if AlarmWindow.ringing(s?.wakeAlert, statusAt: lastUpdated, now: now) { return true }
        guard s?.isSessionRunning ?? false else { return false }
        return AlarmWindow.near(wake: s?.wakeDate(now: now), windowMin: s?.wake?.windowMin, now: now)
    }

    func induce() async {
        await run("induce", confirm: { (s: BedStatus) -> Bool in s.isSessionRunning }) {
            try await self.api.induce()
        }
    }

    /// Preheat (+3), pre-cool (-3) or stop (nil). "Applied" only once the box's status shows it.
    func setPrep(_ dial: Int?) async {
        await run("prep", latestWins: true, confirm: { (s: BedStatus) -> Bool in
            BedPrep.confirmed(s.bedPrep, dial: dial)
        }) {
            let s: BedStatus = try await self.api.setBedPrep(dial)
            self.status = s
        }
    }

    /// Going to sleep: nightstand sensors, the Watch's overnight stream, the bed's program.
    func bedtime() async {
        let running = status?.isSessionRunning ?? false
        await run("bedtime", confirm: { (s: BedStatus) -> Bool in s.isSessionRunning }) {
            try await Bedtime.start(sessionRunning: running)
        }
    }

    /// "I was awake" on the night screen: an awakening for tonight's record; the night goes on.
    func noteAwake() async {
        await run("awakeMark") { try await self.api.nightAwake(reason: "unexplained", source: "phone") }
    }

    func endSession() async {
        await run("end", confirm: { (s: BedStatus) -> Bool in !s.isSessionRunning }) {
            try await self.api.endSession()
        }
    }

    /// The last change to tonight's alarm was turning it off (a Retry must not set one).
    var alarmChangeWasOff = false

    func setWake(time: String, windowMin: Int?, vibrationPower: Int?) async {
        AlarmSwitch.markOn()
        alarmChangeWasOff = false
        await run("setWake", latestWins: true,
                  confirm: { (s: BedStatus) -> Bool in (s.wake?.wakeTime ?? "-").hasPrefix(time) }) {
            try await self.api.setWake(time: time, windowMin: windowMin,
                                       vibrationPower: vibrationPower)
        }
    }

    /// Tonight's alarm off, sent again if the network drops it.
    func clearWake() async {
        let started = Date()
        AlarmSwitch.markOff(started)
        alarmChangeWasOff = true
        AlarmNotifications.shared.cancelAll()      // at once: the request may take a while
        await run("setWake", latestWins: true,
                  confirm: { (s: BedStatus) -> Bool in AlarmLine.isDone(.turnOff, s) }) {
            _ = try await AlarmRetry.send({ try await self.api.clearWake() },
                                          cancelled: { AlarmSwitch.turnedOn(since: started) })
        }
    }

    // MARK: the hero and the insight feed

    /// GET /insights/now and /insights/feed, every 5 minutes while open (every 30 once the box
    /// has said it has neither). A 404 hides the feature; any other failure keeps what showed.
    func refreshInsights(force: Bool = false) async {
        let none = nowMissing && feedState == .missing
        let every: TimeInterval = none ? 1800 : 300
        if !force, let at = insightsAt, Date().timeIntervalSince(at) < every { return }
        insightsAt = Date()
        let d = Store.shared.defaults
        do {
            let r = try await api.insightNow()
            insightNow = r.now
            nowMissing = false
            d.set(r.raw, forKey: "phone.insights.now")
            d.set(Date(), forKey: "phone.insights.now.at")
            d.set(false, forKey: "phone.insights.now.missing")
        } catch {
            if let e = error as? APIError, e.endpointMissing {
                insightNow = nil
                nowMissing = true
                d.set(true, forKey: "phone.insights.now.missing")
            }
        }
        nowTried = true
        do {
            let r = try await api.insightFeed(limit: 3)
            let gone: Set<String> = dismissed
            feed = r.feed.items.filter { (i: InsightItem) -> Bool in !gone.contains(i.id) }
            feedMore = r.feed.more
            feedState = .ready
            d.set(r.raw, forKey: "phone.insights.feed")
            d.set(Date(), forKey: "phone.insights.feed.at")
            d.set(false, forKey: "phone.insights.feed.missing")
        } catch {
            if let e = error as? APIError, e.endpointMissing {
                feed = []
                feedState = .missing
                d.set(true, forKey: "phone.insights.feed.missing")
                d.removeObject(forKey: "phone.insights.feed")
            } else if feedState == .loading {
                feedState = .failed
            }
        }
    }

    /// The row goes at once; the box is told (gone for good, or back after `snoozeDays`), and
    /// the next insight moves up. If the box could not be told, the row comes back with a note.
    func dismissInsight(_ item: InsightItem, snoozeDays: Int?) async {
        guard let i = feed.firstIndex(where: { (x: InsightItem) -> Bool in x.id == item.id }) else { return }
        feed.remove(at: i)
        dismissed.insert(item.id)
        feedNote = nil
        actionTaps += 1
        do {
            try await api.dismissInsight(id: item.id, snoozeDays: snoozeDays)
            await refreshInsights(force: true)
        } catch {
            dismissed.remove(item.id)
            if !feed.contains(where: { (x: InsightItem) -> Bool in x.id == item.id }) {
                feed.insert(item, at: min(i, feed.count))
            }
            feedNote = SendLine.reason(error) + ". It is back in the list."
            actionFailures += 1
        }
    }

    /// An insight's "start this experiment" button; `mark` names its state line.
    func startExperiment(_ key: String, mark name: String) async {
        await run(name) { try await self.api.startExperiment(key: key) }
        if !phase(name).isFailed { await refreshInsights(force: true) }
    }
}
