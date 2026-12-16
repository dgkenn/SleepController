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
    /// True when the last status poll couldn't reach the bed's computer (it is off or offline):
    /// the Home screen then shows the offline card with direct Eight Sleep control.
    var boxUnreachable = false

    // +/- taps: batched (TapBatcher), shown at once, confirmed against the box.
    var batch = TapBatcher()
    /// The level the dial shows until the box confirms it (nil: show the box's own).
    var optimisticLevel: Double?
    private var optimisticAt: Date?
    var dialNote: String?
    /// Bumped on a refused or failed tap (drives the error haptic).
    var dialRefusals = 0
    var sending = false
    private var sendTask: Task<Void, Never>?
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

    /// The day at a glance (GET /watch/today) and where you are: the Home card follows them.
    /// Cached (under a day old) so Home opens with the same cards as last time: without it
    /// the day's cards arrived a moment after launch and pushed the dial down under a finger.
    var today: WatchToday? = AppModel.cachedToday()
    var place: Place = .unknown
    private var todayAt: Date?
    private var roomAt: Date?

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
        return [s.state ?? "", s.mode ?? "", "\(s.powerOn ?? true)", s.wake?.wakeTime ?? "",
                "\(s.wakeAlert?.ringing ?? false)", s.wakeAlert?.snoozedUntil ?? "",
                r(s.headingLevel), r(s.bedNow?.nowLevel, 5), r(s.room?.f)].joined(separator: "|")
    }

    /// A night without the Watch's stream: launch the Watch app into it (at most every 10 min).
    static func kickWatchIfNeeded(_ s: BedStatus) {
        guard Store.testBox == nil, s.needsWatchStream else { return }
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
            let pendingOld = Date().timeIntervalSince(pendingAt ?? .distantPast) > 15
            if let m = pendingMode, s.mode == m || pendingOld { pendingMode = nil }
            if let p = pendingPower, s.powerOn == p || pendingOld { pendingPower = nil }
            if error != nil && busy == nil { error = nil }
            boxUnreachable = false
            confirmOptimistic(s)
            Self.kickWatchIfNeeded(s)
            Self.coverNightIfNeeded(s)
            if changedWake { AlarmNotifications.shared.sync(with: s) }
            if changed {
                // only when something changed: every 5 s this reloaded every widget, rewrote the
                // Live Activity and messaged the Watch -- main-thread work that made taps lag
                LiveNight.sync(with: s)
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
                if case APIError.unreachable = error { boxUnreachable = true }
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
        if roomAt == nil || Date().timeIntervalSince(roomAt!) > 900 {
            roomAt = Date()
            await RoomSensors.shared.sync()
            await WorkRoomAir.shared.sync()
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
    func run(_ name: String, latestWins: Bool = false,
             _ action: @escaping () async throws -> Void) async {
        guard !inFlight.contains(name) else {
            if latestWins { queued[name] = action }
            return
        }
        inFlight.insert(name)
        busy = name
        var next: (() async throws -> Void)? = action
        while let act = next {
            do {
                try await act()
                error = nil
            } catch {
                self.error = error.localizedDescription
            }
            next = queued.removeValue(forKey: name)
        }
        inFlight.remove(name)
        busy = inFlight.first
        if error == nil {
            // the daemon applies within ~1 s; the refresh after it must not hold every button
            // disabled (it did, for ~2 s after any tap)
            Task { [weak self] in
                try? await Task.sleep(nanoseconds: 1_200_000_000)
                await self?.refresh()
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
            sendTask?.cancel()
            sendTask = Task { [weak self] in
                try? await Task.sleep(nanoseconds: 700_000_000)
                guard !Task.isCancelled else { return }
                await self?.sendBatch()
            }
        } else {
            let w = batch.waitS(now: Date())
            dialNote = w > 0 ? "That's as far as the bed goes in one go. One more step in \(w) s."
                             : "The dial is at its end."
            dialRefusals += 1
        }
    }

    private func sendBatch() async {
        let base = optimisticLevel ?? status?.headingLevel ?? -40
        let (steps, deltaF) = batch.take(fromLevel: base, now: Date())
        guard steps != 0, abs(deltaF) > 0.01 else { return }
        optimisticLevel = max(-100, min(100, base + Double(steps) * 10))
        optimisticAt = Date()
        sending = true
        defer { sending = false }
        do {
            try await api.nudge(deltaF: max(-60, min(60, deltaF)))
            error = nil
            if (status?.mode ?? "auto") == "auto" {
                let until = SleepWindow.holdUntil(changedAt: Date())
                holdUntil = until
                Store.shared.defaults.set(until, forKey: "hold.until")
            }
            try? await Task.sleep(nanoseconds: 1_500_000_000)   // the daemon applies within ~1 s
            await refresh()
        } catch {
            optimisticLevel = nil
            optimisticAt = nil
            dialRefusals += 1
            self.error = error.localizedDescription
        }
    }

    /// Clear the expected level once the box reports it, or say so if it never does.
    private func confirmOptimistic(_ s: BedStatus) {
        guard let want = optimisticLevel, let at = optimisticAt else { return }
        if let h = s.headingLevel, abs(h - want) <= 5 {
            optimisticLevel = nil
            optimisticAt = nil
            dialNote = nil
        } else if Date().timeIntervalSince(at) > 12 {
            optimisticLevel = nil
            optimisticAt = nil
            dialNote = "The bed didn't take that change. Try again, or use the Eight Sleep app."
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

    func setMode(_ mode: String) async {
        pendingMode = mode
        pendingAt = Date()
        await run("mode", latestWins: true) { try await self.api.setMode(mode) }
        if error != nil, !inFlight.contains("mode") { pendingMode = nil }
    }

    func setPower(_ on: Bool) async {
        pendingPower = on
        pendingAt = Date()
        await run("power", latestWins: true) { try await self.api.power(on) }
        if error != nil, !inFlight.contains("power") { pendingPower = nil }
    }

    func snooze(minutes: Int? = nil) async {
        await run("snooze") { try await self.api.snooze(minutes: minutes) }
        AlarmNotifications.shared.snoozed(minutes: minutes ?? status?.wakeAlert?.snoozeMin ?? 9)
    }

    func wakeUp() async {
        await run("wake") { try await self.api.wakeUp() }
        if error == nil {
            // "I'm awake" starts the morning light dose: Home offers "Lights off" for a while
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
        if error == nil { lightsOffAt = Date() }
    }

    /// The alarm stops and the lights go off and stay off; the night is not ended (stay in bed).
    func alarmOff() async {
        await run("alarm-off") { try await self.api.alarmOff() }
        if error == nil { lightsOffAt = Date() }
        AlarmNotifications.shared.cancelAll()
    }

    /// From the smart window's start (lights rising) to an hour after the alarm, while a night
    /// runs or the alarm rings: Home shows Snooze / Lights off / Alarm off / I'm awake.
    func alarmNear(now: Date = Date()) -> Bool {
        let s = status
        let ringing = s?.wakeAlert.map { $0.ringing == true || $0.snoozedUntil != nil } ?? false
        if ringing { return true }
        guard s?.isSessionRunning ?? false else { return false }
        return AlarmWindow.near(wake: s?.wakeDate(now: now), windowMin: s?.wake?.windowMin, now: now)
    }

    func induce() async { await run("induce") { try await self.api.induce() } }

    /// Going to sleep: nightstand sensors, the Watch's overnight stream, the bed's program.
    func bedtime() async {
        let running = status?.isSessionRunning ?? false
        await run("bedtime") { try await Bedtime.start(sessionRunning: running) }
    }
    func endSession() async { await run("end") { try await self.api.endSession() } }

    func setWake(time: String, windowMin: Int?, vibrationPower: Int?) async {
        await run("setWake") {
            try await self.api.setWake(time: time, windowMin: windowMin,
                                       vibrationPower: vibrationPower)
        }
    }

    func clearWake() async {
        await run("clearWake") { try await self.api.clearWake() }
        AlarmNotifications.shared.cancelAll()
    }
}
